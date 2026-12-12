"""Prepare only the agent input, following upstream harbor/make_tasks.py."""

import shutil
import sys
from pathlib import Path

import datatables
import recalc
import sanitize_input
from unused_strings import blank_unused


def main(category):
    original = Path(__file__).with_name("input.xlsx")
    target = Path("/app/input.xlsx")
    shutil.copyfile(original, target)
    if recalc.recalc_files_inplace([str(target)]):
        raise RuntimeError("LibreOffice could not recalculate the Verified input")
    datatables.reattach(str(original), str(target))
    blank_unused(str(target))
    sanitize_input.sanitize(target, category)
    problems = sanitize_input.check(target, category)
    if problems:
        raise RuntimeError(f"Verified input failed sanitization: {problems}")


if __name__ == "__main__":
    main(sys.argv[1])
