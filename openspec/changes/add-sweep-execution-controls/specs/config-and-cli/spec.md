## MODIFIED Requirements

### Requirement: Opt-in library-agnostic CLI helpers (`honbu.cli`)
`honbu.cli` SHALL expose library-agnostic helpers without importing Typer:
`validate_override_tokens`, `split_dash_rule`, `select_config_source`,
`resolve_positional_config` (two-channel deduplicated lookup across direct path
and search path, refusing 0 matches, ambiguous >1 unique matches, and run
directories), `confirm`, `exit_on_refusal`, `emit_warnings`, and
`CONVENTIONAL_FLAGS` (including `yes` → `--yes`).

`confirm(question, *, yes)` SHALL return true without prompting when `yes` is set;
SHALL refuse, naming the `--yes` flag, when standard input is not a terminal and
`yes` is not set, so a non-interactive invocation never blocks; and otherwise SHALL
prompt with a default of no.

#### Scenario: Dash-rule catches mistyped options in overrides
- **WHEN** a dash-prefixed token lands in override tokens passed to
  `validate_override_tokens`
- **THEN** it is refused as an unknown option rather than forwarded to Hydra

#### Scenario: Compositor override prefixes pass validation
- **WHEN** override tokens use `+`, `++`, or `~` prefixes
- **THEN** they route to composition unchanged

#### Scenario: Refusal exit preserves defect tracebacks
- **WHEN** a command raises a `HonbuError` refusal under the refusal exit helper
- **THEN** the message is printed and the process exits non-zero without a
  traceback, while any unexpected exception preserves its traceback

#### Scenario: Structured error hook
- **WHEN** a command supplies an error formatter (for example under `--format json`)
- **THEN** refusals can be rendered in that format instead of plain stderr text

#### Scenario: Source selection is independent of flag spelling
- **WHEN** a project parses `--resolved-config` or a positional `<run_dir>` and
  passes the value to `select_config_source`
- **THEN** mutual exclusivity and command-accepted sources are enforced identically

#### Scenario: Forgiving positional config resolves shadowed match and refuses ambiguity
- **WHEN** `resolve_positional_config` runs on a token matching a local shadow
  of a packaged config versus a token matching two distinct filesystem paths
- **THEN** the shadowed match returns one path while the two distinct paths
  refuse as ambiguous listing both candidates and prompting `-c` / `--config`

#### Scenario: Run directory passed to positional config resolver
- **WHEN** a run directory containing `manifest.json` or `config/resolved.yaml`
  is passed to `resolve_positional_config`
- **THEN** it refuses hinting `--resolved` or `--fork-from`

#### Scenario: Confirmation bypassed
- **WHEN** `confirm` is called with `yes=True`
- **THEN** it returns true without reading input

#### Scenario: Non-interactive confirmation without --yes
- **WHEN** `confirm` is called with `yes=False` and standard input is not a terminal
- **THEN** it refuses naming `--yes` instead of waiting for input

#### Scenario: Interactive default is no
- **WHEN** a user presses enter at the confirmation prompt
- **THEN** `confirm` returns false

### Requirement: Opt-in Typer presets (`honbu.cli.presets`)
`honbu.cli.presets` SHALL provide optional Typer presets: `HYDRA_CONTEXT_SETTINGS`,
option factories and `Annotated` aliases (`ConfigOpt` exposing `-c`/`--config`,
`YesOpt` exposing `-y`/`--yes`), `build_materialize_command` (using `--clobber` and
optional `--from <file>`), and N-way `build_compare_command` accepting `@default`,
`@packaged`, `@packaged:<name>`, run directories, and forgiving config names/paths.
Flags that select a project's own stages (for example plan-only or prepare-only
sweep invocations) SHALL remain project-defined rather than presets.

#### Scenario: One-line adoption of conventional Typer options
- **WHEN** a project imports option aliases from `honbu.cli.presets`
- **THEN** its commands share consistent flag names (including `-c`/`--config`
  and `-y`/`--yes`), types, and help text while retaining full Typer validation
  and completion

#### Scenario: Customized flag spelling via factory
- **WHEN** a project uses an option factory to rename a flag or customize help
- **THEN** it keeps the preset's type and behavior under its own CLI spelling

#### Scenario: Project skips Typer presets
- **WHEN** a project uses Click, `argparse`, or hand-written Typer options
- **THEN** it never imports `honbu.cli.presets` and all of `honbu.core`,
  `honbu.flow`, and `honbu.cli` work identically

#### Scenario: Mountable materialize and compare builders use harmonized flags
- **WHEN** projects mount `build_materialize_command` or `build_compare_command`
- **THEN** materialize uses `--clobber` and `--from` while compare accepts
  N-way operands including `@default`, `@packaged`, and `@packaged:<name>`
