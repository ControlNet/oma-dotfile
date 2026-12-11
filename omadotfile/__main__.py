"""`python3 -m omadotfile [--oauth] [--all] [--dry-run | --check]`: install from the checkout this package is in."""

import sys

from omadotfile.cli import main

main(sys.argv[1:])
