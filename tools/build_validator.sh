#!/bin/sh
# Builds EigenMol's declaration validator, `eigenmol-plugin-check`, from a
# stated EigenMol commit, so a conformance record names the exact code that
# judged a release.
#
#   tools/build_validator.sh <eigenmol checkout> <commit> [output folder]
#
# The parts of the commit's tree the crate reads (`rust/`, and the validation
# fixtures `docs/validation` and `fixtures/validation` it embeds; override with
# EIGENMOL_VALIDATOR_PATHS, or set it to "." for the whole tree) are exported
# with `git archive` (the checkout's working tree and branches are not touched)
# and built headless: `cargo build --release
# --no-default-features --bin eigenmol-plugin-check`. Prints the binary's path,
# its SHA-256 and the full commit, and the `record` command to run. Needs git
# and a Rust toolchain; downloads crates the first time. Runs no plugin.
set -eu

if [ "$#" -lt 2 ]; then
  echo "usage: tools/build_validator.sh <eigenmol checkout> <commit> [output folder]" >&2
  exit 2
fi
checkout=$1
commit=$(git -C "$checkout" rev-parse --verify "$2^{commit}")
out=${3:-"${TMPDIR:-/tmp}/eigenmol-validator-$commit"}
mkdir -p "$out/src"
if [ ! -f "$out/src/rust/Cargo.toml" ]; then
  # shellcheck disable=SC2086 # the paths are a list
  git -C "$checkout" archive "$commit" ${EIGENMOL_VALIDATOR_PATHS:-rust docs/validation fixtures/validation} \
    | tar -x -C "$out/src"
fi
cargo build --release --no-default-features --bin eigenmol-plugin-check \
  --manifest-path "$out/src/rust/Cargo.toml" --target-dir "$out/target" >&2
binary="$out/target/release/eigenmol-plugin-check"
if command -v shasum >/dev/null 2>&1; then
  digest=$(shasum -a 256 "$binary" | cut -d' ' -f1)
else
  digest=$(sha256sum "$binary" | cut -d' ' -f1)
fi
echo "validator: $binary"
echo "sha256:    $digest"
echo "commit:    $commit"
echo
echo "python3 tools/catalog.py record <id> <version> --validator '$binary' \\"
echo "    --eigenmol-commit $commit --signed-off-by '<your name>'"
