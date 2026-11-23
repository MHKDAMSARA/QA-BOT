"""Security scanners: external programs that write SARIF files."""

from qa.scanners.base import ScanOutput, ScannerSpec
from qa.scanners.registry import get_spec, known_scanners
from qa.scanners.run import area_for, run_all, run_scanner

__all__ = ["ScanOutput", "ScannerSpec", "area_for", "get_spec", "known_scanners", "run_all", "run_scanner"]
