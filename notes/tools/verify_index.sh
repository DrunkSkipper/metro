#!/bin/zsh
# The index as a tree of its own: exported to notes/scratch/idx_tree (gitignored, as is its log), linted
# and tested there — the
# venv's python over the tree's OWN sources (PYTHONPATH: the venv's `metro` is an editable install
# pointing at the real tree, which a plain run would import instead) and its own tests. A commit is
# checked before it is made.
# usage: zsh notes/tools/verify_index.sh [quick]   (`quick`: tests/test_session.py alone)
root=$PWD
tree=$root/notes/scratch/idx_tree
rm -rf $tree && mkdir -p $tree
git archive "$(git write-tree)" | tar -x -C $tree
cd $tree
py=$root/.venv/bin/python
$py -m ruff check -q src tests; echo "ruff check exit=$?"
$py -m ruff format --check -q src tests; echo "ruff format exit=$?"
PYTHONPATH=$tree/src $py -c "import metro.session as s; print('metro imported from', s.__file__)"
if [[ $1 == quick ]]; then
  PYTHONPATH=$tree/src $py -m pytest -q -p no:cacheprovider tests/test_session.py > $root/notes/scratch/verify_out.txt 2>&1
else
  PYTHONPATH=$tree/src $py -m pytest -q -p no:cacheprovider > $root/notes/scratch/verify_out.txt 2>&1
fi
echo "pytest exit=$?"
grep -vE "Loop <_UnixSelectorEventLoop|^\s*$" $root/notes/scratch/verify_out.txt | tail -14 | cut -c1-170
cd $root && rm -rf $tree
