# rpmdrake-ng

Modern graphical package manager for Mageia Linux.

rpmdrake-ng is a Qt6-based graphical interface for managing packages on Mageia Linux. It is built on top of the urpm-ng core library, providing a modern and responsive user experience.

> **Where this project lives.** Development happens on
> [lab.mageia.biz](https://lab.mageia.biz/maat/urpm-ng) and on Mageia's own
> forge, `git.mageia.org`, browsable at
> [gitweb.mageia.org](https://gitweb.mageia.org/software/rpm/urpm-ng). The
> GitHub and GitLab repositories are mirrors kept as a backup: they are no
> longer the reference, and a patch or a report opened there may go
> unnoticed.

![The package list, filtered by category and state](screenshots/package-list.png)

![Four packages downloading at once, each from its own mirror](screenshots/parallel-downloads.png)

## Features

- **Fast search**: Incremental package search with debouncing
- **Package management**: Install, remove, and update packages
- **System updates**: View and apply available updates
- **Media configuration**: Manage package repositories
- **Transaction preview**: Review changes before applying
- **Parallel downloads**: Progress display with multiple download slots
- **Keyboard shortcuts**: Efficient navigation without mouse

## Prerequisites

### Distribution

Mageia 9 or Mageia 10.

### Dependencies

rpmdrake-ng requires urpm-ng-core. See the [main README](../README.md) for urpm-ng installation.

## Installation

rpmdrake-ng is not in the official Mageia repositories yet. It is published
in the mgabiz media next to urpm-ng, which means there is nothing to
download by hand.

### With urpm-ng

`geturpm.sh` installs rpmdrake-ng along with the `desktop` and `all` sets,
so a machine set up that way already has it. See
[urpm-ng installation](../README.md#installation).

### On a machine that already reaches the media

As root:

```bash
urpm install rpmdrake-ng
```

urpm-ng has to be installed first either way: rpmdrake-ng is built on its
core library and is useless without it.

## Usage

Launch from the application menu or run:

```bash
rpmdrake-ng
```

### Keyboard shortcuts

| Key | Action |
|-----|--------|
| Ctrl+F | Focus search |
| Ctrl+A | Select all visible |
| Escape | Deselect all |
| Ctrl+I | Install selected |
| Ctrl+R | Remove selected |
| Ctrl+U | Update selected |
| Ctrl++ | Zoom in |
| Ctrl+- | Zoom out |
| F5 | Refresh package list |

## Architecture

```
rpmdrake/
├── common/           # Shared code (models, controller, interfaces)
│   ├── interfaces.py # ViewInterface ABC
│   ├── models.py     # PackageDisplayInfo, FilterState
│   └── controller.py # Business logic, async search
├── qt/               # Qt6 implementation
│   ├── main.py       # Entry point, MainWindow
│   ├── view.py       # QtView implements ViewInterface
│   └── widgets/      # UI components
│       ├── search_bar.py
│       ├── package_list.py
│       ├── filter_panel.py
│       └── download_progress.py
└── helper/           # Root privilege helper
    └── transaction_helper.py
```

## Building RPM

```bash
cd rpmdrake
make rpm
```

## License

GPL-3.0-or-later

## See Also

- [urpm-ng](../README.md) - Core package manager
- `man rpmdrake` - Manual page
