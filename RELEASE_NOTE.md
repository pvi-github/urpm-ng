URPM & Rpmdrake-NG <Testing> 0.9.15:


> ** WARNING - the `distupgrade` feature is still young.**  Only
> use it on a machine you can afford to lose and reinstall, or on a
> machine you can snapshot and restore (VM, Clonezilla, btrfs/LVM
> snapshot…).  Every failure report makes the next version safer.

A release about what has to survive something.  A hold has to survive
a dependency solve that would otherwise move the package anyway.  A
rule has to survive the process that asked for it, since the one thing
it may need to do is read the code that has just replaced its own.  A
medium has to survive the archiving of its release, which Mageia
announces nowhere.  And a transaction has to survive urpm-ng upgrading
itself underneath it.

All four now hold.  Along the way you gain `urpm skip`, a disc in the
drive as a source for the media it carries, a release surveyed before
its mirrors are trusted, and a machine that stays usable while several
gigabytes are written to it.

## What's Changed

### Major Features

- **A hold holds, and `urpm skip` arrives.**
  - One `SOLVER_LOCK` per installed hold, so an upgrade that could only
    happen by moving a held package is set aside and reported, naming
    the hold libsolv itself pointed at.  A hold had until now meant "do
    not ask to upgrade this", the job being left out while nothing
    stopped libsolv from moving the package as somebody else's
    dependency.
  - `urpm hold` gains `add/remove/list`; `unhold` stays as an alias and
    says the grammar changed.
  - `urpm hold add $(rpm -q firefox)` freezes that build.  A spec is
    resolved to the installed build it names before anything is
    written, rather than recorded verbatim while the lock is posted for
    a name the rpmdb knows, and what was frozen is kept.
  - Naming a held package on a command line overrides its hold, after a
    confirmation that replays the reason you recorded.  No terminal and
    no `-y` refuses.
  - `urpm skip add/remove/list` masks candidates from the media, kept
    in `/etc/urpmi/skip.list` so urpmi and urpm-ng read one list.  The
    mask was applied by the SQLite loader alone, which only runs when a
    synthesis is missing or unreadable, so on a normal machine it never
    applied: four packages in `skip.list` were left out by urpmi and
    offered by us.  An empty `skip.list`, the shipped one, costs
    nothing.

- **A rule can act once urpm is gone.**
  - What defines this mechanism is the moment it acts, so the moment is
    what the vocabulary gained: `on-completion`, the existing one, and
    `after-exit`.
  - Two things escape the first by construction, and both are about the
    process rather than the action.  It cannot see the code that has
    just replaced its own, having imported its modules before rpm wrote
    them, and it cannot let go of the database it holds for the length
    of the operation.
  - The deferred half forks, then replaces itself at once with a fresh
    interpreter, which is the one that reads the installed code and
    does the waiting.  Waiting before the exec held the database, its
    WAL and its shared memory open for the length of the wait, which
    stops the WAL from being consolidated.
  - `migrate-db` joins the verbs, declared as existing at the deferred
    moment only: a rule asking for it under `on-completion` is refused
    at load time rather than accepted and found powerless.
  - Every deferred action writes a waiting line in the history before
    urpm goes, since it then happens with nobody watching.  The line
    carries the rule that asked, the verb, its subject and what came of
    it, which on a failure is the only account anyone will ever get.

- **A release that has been archived is followed.**
  - Mageia publishes nothing about its archives: an archived release
    simply leaves the mirror API.  A medium configured before the move
    kept pointing at mirrors that had purged it, every sync answered
    404, and only a hand edit could repair it.
  - The archive roots are held as data, overridable with
    `[server] archive_roots`, and the API is asked once when every
    server of an official medium has refused the file outright.  That
    decision is taken on the HTTP status and never on a sentence
    written for a human, so a timeout or a certificate error repoints
    nothing.
  - `urpm init --release 9` asks the archive rather than sending you to
    find a URL we already know, and `--distrib URL` accepts a
    distribution tree named outright, for which no list is fetched and
    no geographic filter applies.
  - The mesh rests on every official mirror carrying the whole tree,
    and that stops being true once a release is archived: mirrors purge
    it one by one, some one architecture only.  `urpm server test`
    surveys the release, one HTTP code per server, and `urpm server
    list` shows the verdict.

- **A mounted disc is a source for the media it carries.**
  - A pressing is not a medium of its own: measured on a Mageia 10
    x86_64 disc, its 4488 core packages all match the mirror's Core
    Release at identical NEVRA.  So `urpm media add-cdrom` reads a
    mounted disc's media.cfg and attaches its trees to the media that
    match.
  - A disc stores an identity, never a mount point.  Every operation
    finds it by reading the mount table and testing that the medium's
    own synthesis is readable underneath, as urpmi does.
  - Metadata keeps preferring a mirror, a pressing being a subset and
    letting it win having shrunk a medium to 33 packages, while files
    prefer the disc: it is local and spares the shared mirrors.
  - The download plan takes a local source out of the bandwidth
    arithmetic entirely.  It had been entering it at the 1 KB/s
    fallback and serving 359 packages of 2748 where the disc carried
    70% of them.

- **The machine stays usable during a long operation.**
  - A tester's mga9 to mga10 upgrade froze the whole desktop for
    minutes, no console on Ctrl-Alt-F4, down to a D-Bus reply timing
    out.  Swap was untouched and 1.5 GB was free: the device was
    saturated and the session starved behind it.
  - `ionice` could not prevent it.  An I/O priority covers the reads
    and synchronous writes a process issues, never the gigabytes of
    dirty pages the kernel flushes later on its behalf.
  - The transaction and the download now run in a cgroup v2 of their
    own, through sysfs alone, with no systemd-run and no slice.  `io`
    without `memory` is refused rather than accepted as a fix, since it
    would govern reads only.
  - The weight is relative by design: urpm-ng runs on a 2 GB laptop and
    a 128 GB workstation and cannot know which, so a weight costs an
    idle machine nothing and is consulted only under contention.

- **One capability grammar, on both halves of the catalogue.**
  - 0.9.14 fixed the libsolv half and named what it left open.  The
    synthesis stores a dependency as one string, constraint included,
    and `whatrequires` compared the bare name for equality, so it never
    matched a versioned entry: 116 995 of the 516 011 requires rows on
    a full install, 22.7%.
  - A capability name was also stopped at its first `[`, which a
    PEP 508 extra puts inside the name.  400 provided capabilities and
    55 required ones are in that shape in mga10, and a BuildRequires
    sitting in Core Release could not be found.
  - A boolean dependency now goes to `pool.parserpmrichdep`: no
    `pool.select` flag evaluates one, not even `SELECTION_REL`.

- **`--json` is answered by `search` and `show`.**  The flag comes from
  the shared display parent, so thirty-three parsers accept it, and
  these two are the first to honour it.  Both answer before anything is
  phrased for a human, with a deliberate list of fields rather than the
  database row as it stands.  The thirty-one others accept the flag and
  ignore it, as before.

- **`[display] show_all` decides whether long lists come out whole**,
  for the install plan, the skip reasons, the dependencies of a history
  entry, the files of `urpm find` and the distupgrade plan.  Written by
  `urpm config show-all yes|no`, with `--show-all` and `--no-show-all`
  as a pair overriding it for a single run.

- **A pasted package spec is arbitrated rather than cut.**  Mageia
  ships Names shaped exactly like a name-version-release,
  `kernel-desktop-devel-6.18.22-1.mga10` among them, so no syntactic
  rule tells those from a versioned spelling.  The media side asks the
  catalogue and the installed side asks rpm's own `RPMDBI_LABEL` index,
  so `urpm mark auto $(rpm -qa | grep firefox)` stops reporting every
  one of them as not installed.

### Bug Fixes

- **A committed transaction was failed by its own tail.**
  - Upgrading urpm-ng with urpm replaces its own files mid-transaction,
    so from the commit onwards the process holds two generations of its
    own code.  The new tail called an in-memory object with an argument
    its class did not have yet, and a committed, recorded transaction
    ended on a `TypeError` and exit code 1.
  - Nothing in the old version could prevent it, the call being written
    in the new one.  `urpm/core/mixed_code.py` owns the four shapes
    this takes, and a probe replays a real 0.9.13 upgrade in a child
    interpreter, which found three of them.
  - The tail can no longer fail a committed operation, nor can a second
    Ctrl+C unmake one.

- **The per-package verdicts reach the parent under smart sync.**
  - There the parent returns to its caller as soon as the extractions
    are over, so it never reads the message that ends the operation.
    That message was only sent when it had a README to deliver, so a
    transaction without one left every package row on the `planned`
    status it was opened with: 24 rows out of 1912 on a live machine
    had reached `done`.
  - Since every post-operation rule matches on `done`, the rules 0.9.14
    brought to life could still not fire here.
  - The D-Bus path, the one an upgrade from Discover takes, now writes
    its history too, and answers its `GetUpdates` before stepping
    aside: packagekitd addresses us by our unique connection name, its
    call arrived five milliseconds before our own `ReleaseName`, and
    Discover reported a disconnection for an operation that had
    succeeded.

- **A deferred action handed over by the D-Bus service was killed
  before it could act**, every time, while the same action from the
  command line completed every time.  A process forked from a systemd
  unit stays in that unit's cgroup, and `urpm-dbus.service` has the
  default `KillMode=control-group`: what the watcher waits for is that
  service going away, so it was signalled at the exact instant it was
  meant to act.  It leaves for a cgroup of its own first.

- **urpmd stranded two descriptors per request.**  Reported from a beta
  tester: a core at 100% and a log filling with "Too many open files".
  Closing the connections is not the fix, SQLite's unix VFS deferring
  the close of the main database file while the process holds another
  connection to the same inode.  A finished thread's connection is
  reused instead, and 1000 sequential requests settle at 5 descriptors
  where they used to need 2000.

- **A mirror in the middle of its rsync was imported as the truth.**
  `MD5SUM` sorts before `synthesis.hdlist.cz`, so such a mirror
  publishes the new checksums while still serving the previous
  synthesis.  The two hashes were never compared: the medium went into
  the database short of several hundred packages, and the freshness
  shortcut then answered "up to date" for good.  A packager hit it as a
  BuildRequires no package in the medium could satisfy.

- **A stalled mirror held an archived release undiscoverable.**  A
  mirror that times out says nothing about the file, yet counted as
  "did not refuse", so one slow server kept the verdict false for ever.
  Exhausted retries now charge the server and take it out of the pool,
  and the relocation a repointing causes is reported rather than
  silent.  A certificate that does not cover its own host name is
  treated as a permanent condition of that host, where twenty-one
  packages had cost some sixty attempts.

- **SQLite's parameter ceiling, hit in the field at 34 373 values**, a
  medium whose metadata source changed to a smaller one leaving that
  many obsolete rows to drop.  `media update` died on "too many SQL
  variables" after the download had already succeeded.

- **A 32-bit machine came out of a release upgrade with every medium
  disabled.**  A release's x86_64 catalogue declares no 32-bit section
  at all, so the foreign tree was never fetched; stage 1 now follows
  each architecture the source media were enabled on, non-fatally.  The
  inheritance key also compared architectures as literal strings, and
  that tree was renamed from i586 to i686 between 9 and 10.

- **Sixty target media created, none enabled, and libsolv blamed for
  returning no action.**  The inheritance was keyed on a short name
  only our own catalogue produces, so media that came from urpmi's
  configuration matched nothing, and an empty set of matches was read
  as "nothing was enabled" rather than "the mapping could not be
  made".

- **A custom medium was tagged with this machine's release number.**
  Wrong on a cauldron, where the release is called cauldron and the
  number is what it will be called later, and wrong on a foreign root.
  The media already configured answer first, a release they agree on
  being the bucket the new row belongs in.

- **A local medium declared by a bare path was left behind** by the
  post-upgrade urpmi sync, so a release upgrade ended with urpmi still
  pointing at the previous release's discs.  A local medium is also
  never disabled for being unreachable: a disc out of the drive is
  absent without being gone.

- **An image could not install urpm-ng-core from its own media.**  The
  probe ran `urpm q --qf`, and `q` is `search`, which has no `--qf`: it
  exited 2 on every image ever built, so every image looked as if it
  had no media at all.  The order between the two sources was wrong
  too, so `urpm image update` reported a refreshed image that had not
  moved, and a cached minimal image now records where its media came
  from, October's live mirrors and December's archive having compared
  equal.

- **`podman unshare` is handed the operator's environment again.**  It
  resolves `HOME` and the `XDG_*` variables into its rootless storage
  before it execs anything, so the hermetic bootstrap environment sent
  it looking under the chroot, ignoring your `storage.conf` and falling
  back on a rootful path it has no right to create.

- **The local medium of a chain build was never created.**  `urpm media
  add` takes one positional and the chain passed three, so argparse
  exited before doing anything, every time.  A package built at step N
  stayed invisible at step N+1, which is the one thing that medium is
  for.

- **A transaction counted what it asked for, not what happened.**  rpm
  reports the end of an installation even when the payload failed to
  extract, so a transaction that installed nine of ten announced ten.
  Install, remove, autoremove, cleandeps, undo and rollback judge their
  outcomes now, name what stayed behind on stderr and exit 2.

- **`urpm install` answered "Nothing to do" where the medium carried a
  newer build**, and a chroot plan was computed against the host,
  `@System` having been filled by a loader that dropped every path
  requirement: 3058 solvables without `REPO_USE_ROOTDIR`, 2 with it.

- **The bloc choice installed 8.9 out of 8.4, 8.9 and 8.10.**  The
  `--prefer` dialog had been taught rpm ordering, the bloc choice had
  not, and the bloc choice is the one that installs.

- **`urpm genmedia` stopped on "error reading package header"** and
  said nothing else: not which file, not why.  The failure names the
  file and its size, a 0-byte RPM saying its own cause at a glance, and
  `--no-bad-rpm` is consulted at last.

- **A spec's `%include` was resolved against `$HOME`**, which is wrong
  for a spec sitting in an rpmbuild tree whose `SOURCES` holds the
  included file.

- **A missing file index could not be repaired.**  `urpm f` told you to
  run `urpm media update`, which answered "up to date" and skipped the
  medium, leaving you inside a closed loop.  `cache stats` and `cache
  flush` were also looking under `~/.cache/urpm`, where no payload ever
  lives, and reported no cache on 1.3 GB of it.

- **The progress widget opened a blank band and erased the summary**,
  defining a scroll region homing the cursor as part of its definition.

- **A redirected log told the story backwards**, Python buffering a
  redirected stdout in blocks where a container or an rpm scriptlet
  writes to the same descriptor directly: in an image build log, both
  phase announcements arrived after the 1265 lines of the container
  they introduced.

- **`geturpm.sh` installs on a machine that has no urpm-ng, and stops
  there.**  Deducing where urpm-ng should come from was the mistake:
  the script short-circuited to an upgrade as soon as a medium offered
  the package, which stopped meaning "mgabiz is declared" once urpm-ng
  landed in the official repositories.  A machine that already has
  urpm-ng is now told so and pointed at the media add, update and
  upgrade commands, upgrading being urpm-ng's own job.

### Improvements

- **The shell completion describes the CLI that exists.**  An audit
  against argparse found drift in every direction: 45 subcommands
  offered flags that sit on the parent of a group, `update` offered
  `--files` where the flag is `--force`, `media set` offered four flags
  that do not exist, `audit`, `genmedia` and `system` were routed to no
  handler at all, and some sixty real options were never proposed.
- **A new guard reads every `urpm` command line the sources hand to a
  container**, found in the tree rather than listed by hand, and
  requires that the real parser accept it and that a command defining a
  non-interactive switch be given it.
- **Two installed builds of a package no longer merge into one size.**
  `rpm -q --qf "%{SIZE}"` with no newline hands back every build's size
  glued together, and a reference total came out at 166 TB.
- **The orchestrator tests stop reading the machine's own reboot
  state**, which made them pass or fail according to whether whoever
  ran them had rebooted.
- **Code and comments in English throughout**: 28 test files and 31
  product files were translated, the token streams compared before and
  after so that no string literal differs and no msgid moved.
- **`Requires: bm` is dropped**, nothing in the shipped code invoking
  bm anywhere, and urpmd is restarted once on an upgrade instead of
  twice.
- **The seven manual pages are aligned with the CLI**, with a test that
  keeps it true in both directions.  man/en had been missing eleven
  options and the whole `urpm system` section.
- **The project left GitHub for Mageia's forge**, in the clone command,
  the issue tracker, the five AppStream metainfo files and the BUGS
  section of the sixteen man pages.
- **First-pass translations in the six languages** for every new
  message, and `po/POTFILES.in` now lists the helper modules whose
  strings had been shipping untranslated while msgfmt reported 100%.


**Full Changelog**: https://gitweb.mageia.org/software/rpm/urpm-ng/log/?h=release/0.9.x
