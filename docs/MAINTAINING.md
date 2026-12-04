# Maintaining the catalog

## How a listing reaches users

1. A contributor opens a pull request adding or changing `plugins/<id>.json`
   and the regenerated `index.json`.
2. The **Validate catalog** workflow runs: the validator's tests, the entry
   rules, `index.json` regenerated and compared, and the packages of the
   releases **the change adds or edits** downloaded and compared with their
   entries (SHA-256, size, the id, version, platforms and specification
   version inside `plugin.json`) — `tools/catalog.py verify --changed
   origin/main`. A release whose version, address, checksum, size, platforms
   and specification are unchanged is not downloaded again, so a pull request
   costs what it changes however many plugins are listed. The ZIP is read in
   memory and never extracted or run. The token is read-only, and a fork's
   pull request receives no secrets.
   The **configuration admission** (EigenMol Plugin Specification 1.4) is
   part of `verify`: EigenMol's own validator (`eigenmol-plugin-check
   --manifest-only --json`, found as `EIGENMOL_PLUGIN_CHECK` or on the PATH)
   judges the manifest read from the package — usable, and **1.4 compliant
   when any action declares engine settings**. The public runner has no
   validator, so there the admission is read from the release's
   **conformance record** (below). A release with neither is reported as
   `configuration NOT checked` and the step fails with exit 3: an unchecked
   release is never a green check.
3. A maintainer reviews the pull request. **Passing the checks does not merge
   anything.** Before merging a release, the maintainer builds the validator
   from a stated EigenMol commit, runs `tools/catalog.py record`, and commits
   the record to the pull request (below); the check then passes on that
   record.
4. The maintainer merges. `main` is what EigenMol reads, so the listing is
   live once GitHub's raw file host refreshes (a few minutes).

`main` is protected: changes arrive through pull requests, the workflow has to
pass, and a code owner's approval is required. Branch protection does not
apply to repository administrators (`enforce_admins` is off), so the owner can
fix the catalog directly in an emergency; the workflow still runs on every
push to `main`, and weekly.

## Conformance records

A record is a maintainer's run of EigenMol's validator over one release,
committed beside the entry so the public CI (which has no validator) can admit
the release and anyone can see what judged it.

```sh
# 1. Build the validator from a stated EigenMol commit (headless, no GPU, no
#    plugin is run). Prints the binary, its SHA-256 and the full commit.
tools/build_validator.sh ~/workspace/eigenmol <commit>

# 2. Run it on the release and write the record. Downloads the package (or
#    --package FILE), holds it to the entry's SHA-256, reads plugin.json from
#    the ZIP and runs `eigenmol-plugin-check --manifest-only --json` on it.
python3 tools/catalog.py record <id> <version> \
    --validator <path printed above> --eigenmol-commit <commit> \
    --signed-off-by "<your name>"

# 3. Commit conformance/<id>/<version>.json with the pull request.
```

`record` writes nothing for a package that is not the listed one or a release
the validator does not admit. The record
(`eigenmol-plugin-conformance-record` schema 1) states the plugin id and
version, the package's SHA-256, the SHA-256 of the `plugin.json` inside it,
the validator (`eigenmol-plugin-check`, the SHA-256 of the binary that ran, the
EigenMol commit it was built from, and the version the validator reports, when
it reports one), the result (valid, the compliance level, admitted), the
validator's whole JSON report, when, and who signed it off.

`verify` (and so the pull-request check) admits a release by its record only
when the record is about exactly that package and that `plugin.json`, and the
admission rule applied again to the stored report admits it; a record that
names other bytes, another manifest or a refusing report fails. When the
validator is available as well (`EIGENMOL_PLUGIN_CHECK`), it is run and a
committed record must also agree with the package. `validate` refuses a record
for a release the catalog does not list and a record missing what it must
state. A record is evidence of a check, not a signature: review its diff like
any other file.

## What the reviewer looks at

The automatic checks cannot judge these:

- **Is it what it says?** The `summary` and `description` describe what the
  plugin computes and do not claim more than it does. A docking score is not
  presented as an affinity; an estimate is not presented as a measurement.
- **Is the network declaration true?** Read the plugin's source for network
  calls in its run path. A plugin that sends a user's structures or results
  anywhere has to say so in `network.note`.
- **Is the source readable?** `source_repository` leads to the code that is in
  the package, or the description says why it does not.
- **Is the publisher entitled to list it?** The contributor publishes the
  plugin or has the publisher's permission; the `license` is stated.
- **Does the id belong to the publisher?** An id in someone else's namespace
  (`org.aigenmol.*`, another organisation's domain) is not accepted from a
  third party.
- **Is the category right**, and is the entry free of tracking links?
- **Are the settings understandable?** The validator says whether the
  declaration is complete; the reviewer reads whether it is *true*: the
  ranges and choices are the ones the engine or adapter really accepts, the
  suggested values are suggestions (not a hidden restriction), presets cite a
  real source, and `engine_accepts` matches the engine's own documentation.

Ask for changes in the pull request. Decline a listing that cannot be fixed.

## Ongoing care

- `main` runs the metadata checks only: every package on `main` was
  downloaded and verified by the pull request that added it.
- The weekly run checks the metadata and, as a separate job that never turns
  the run red, asks each plugin's **newest** package address whether it still
  answers (`tools/catalog.py availability`: one HEAD request, or a one-byte
  ranged GET where the server refuses HEAD with 403, 405 or 501; redirects
  only to HTTPS, at most five; at most 300 addresses, 15 s each, 15 minutes in
  all; `--all` asks about every release). With more than 300 listings the
  weekly runs **rotate**: the addresses are ordered by a SHA-256 of the cycle,
  the id and the version, and week *w* asks batch *w mod n* of *n*, so every
  listing is asked once every *n* weeks (four for 1,000) with no state kept
  between runs. `--week N` re-runs a given week's batch.
  That is **availability, not integrity**: a
  package whose bytes changed under the same address is caught by the
  checksum EigenMol holds every download to at install time, not by this run.
  A failure means a package disappeared: open an issue with the publisher,
  and remove the version (or the listing) if it is not fixed.
- To download and verify particular plugins again, run the workflow by hand
  (**Actions ▸ Validate catalog ▸ Run workflow**) with their ids.
- Respond to listing-problem issues; remove a dangerous listing first and
  discuss afterwards.
- `index.json` is regenerated by `python3 tools/catalog.py build` and is never
  edited by hand.

## Changing the format

EigenMol reads `schema_version` 1 and ignores fields it does not know. Adding
an optional field is compatible. Anything else — a new required field, a
changed meaning — is `schema_version` 2, and an EigenMol that reads only 1
refuses the whole document with a sentence saying a newer EigenMol is needed.
Change the format only together with an EigenMol release that reads it, and
keep serving schema 1 until those users have moved.
