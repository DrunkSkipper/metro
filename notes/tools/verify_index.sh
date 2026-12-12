#!/bin/zsh
# The index as a tree of its own: exported to notes/scratch/idx_tree (gitignored, as is its log), linted
# and tested there — the venv's python over the tree's OWN sources and its own tests. A commit is
# checked before it is made.
#
# Two traps, both bitten (v0.3.0, 2026-12-12): the venv's `metro` is an EDITABLE install of the real
# checkout, so if PYTHONPATH names nothing the run tests the working tree and says nothing; and after
# `cd` into the tree a RELATIVE path to it resolves inside itself — which is how PYTHONPATH named
# nothing. The tree's path is absolute here, and the run PROVES its import before a test runs.
# usage: zsh notes/tools/verify_index.sh [quick]   (`quick`: tests/test_session.py alone)
root=$PWD
tree=$root/notes/scratch/idx_tree
rm -rf $tree && mkdir -p $tree
git archive "$(git write-tree)" | tar -x -C $tree
cd $tree
py=$root/.venv/bin/python
$py -m ruff check -q src tests; echo "ruff check exit=$?"
$py -m ruff format --check -q src tests; echo "ruff format exit=$?"
PYTHONPATH=$tree/src $py -c "import metro.session as s, sys; w = s.__file__; print('metro imported from', w); sys.exit(0 if w.startswith('$tree/') else 'REFUSED: the working tree would be tested, not the exported one')" || {
  echo "REFUSED: the exported tree is not what would be tested"; cd $root && rm -rf $tree; exit 1; }
if [[ $1 == quick ]]; then
  PYTHONPATH=$tree/src $py -m pytest -q -p no:cacheprovider tests/test_session.py > $root/notes/scratch/verify_out.txt 2>&1
else
  PYTHONPATH=$tree/src $py -m pytest -q -p no:cacheprovider > $root/notes/scratch/verify_out.txt 2>&1
fi
echo "pytest exit=$?"
grep -vE "Loop <_UnixSelectorEventLoop|^\s*$" $root/notes/scratch/verify_out.txt | tail -14 | cut -c1-170
cd $root && rm -rf $tree
